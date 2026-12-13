/**
 * The Channels page (channels.md §10). It is drawn from what the server says
 * can be connected, so these tests use a tool that does not exist: nothing on
 * the page may depend on knowing one.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { ChannelsPage } from "./ChannelsPage";
import { refreshChannels } from "../lib/refreshChannels";
import { useSessionStore, type Agent } from "../stores/sessionStore";
import type { ChannelInfo, ChannelKindInfo } from "../api";

const signsIn: ChannelKindInfo = {
  kind: "far",
  display: "Farspeaker",
  sign_in: "oauth",
  fields: [],
  guides: [
    { app: "Farspeaker", steps: ["Open Friends.", "Paste the address."] },
    { app: "Nearspeaker", steps: ["Open Neighbours."] },
  ],
  steps: ["Sign in here."],
  address: "https://octo.example/channels/far",
};
const pairs: ChannelKindInfo = {
  kind: "pigeon",
  display: "Pigeon",
  sign_in: "pairing",
  fields: [{ name: "token", label: "Loft token", secret: true, help: "From the loft." }],
  guides: [],
  steps: ["Make a loft."],
  address: null,
};

const channel = (o: Partial<ChannelInfo> = {}): ChannelInfo => ({
  id: "c1",
  name: "Farspeaker",
  kind: "far",
  app: "Farspeaker",
  agents: [{ id: "a1", name: "Octo", description: "Runs Octopus", may_read: true }],
  state: "active",
  error: null,
  strangers: 0,
  created_at: "2026-12-01T00:00:00Z",
  last_message_at: null,
  ...o,
});
const loft = (o: Partial<ChannelInfo> = {}) =>
  channel({ id: "x1", name: "Pigeon", kind: "pigeon", app: "@loft", ...o });

const agent = (id: string, name: string, channels_may_read: boolean) =>
  ({ id, name, avatar: null, channels_may_read }) as unknown as Agent;

let channels: ChannelInfo[];
let calls: { path: string; method: string; body: unknown }[];
let refuse: string | null;

const respond = (body: unknown, status = 200) =>
  new Response(status === 204 ? null : JSON.stringify(body), { status });

let noAccount = false;

beforeEach(() => {
  noAccount = false;
  channels = [];
  calls = [];
  refuse = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      const method = init?.method ?? "GET";
      if (method === "GET")
        return respond(
          noAccount ? { channels, kinds: [pairs], needs_account: true } : { channels, kinds: [signsIn, pairs] }
        );
      calls.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      if (refuse) return respond({ detail: refuse }, 409);
      if (method === "DELETE") return respond(null, 204);
      if (method === "POST")
        return respond({
          channel_id: "x1",
          code: "coo-coo",
          link: "https://pigeon.example/?start=coo-coo",
          expires_at: "2026-12-10T10:00:00Z",
        });
      if (method === "PATCH") {
        const { description } = JSON.parse(String(init?.body));
        channels = channels.map((c) => ({
          ...c,
          agents: c.agents.map((a) => ({ ...a, description })),
        }));
        return respond({ ...agent("a1", "Octo", true), description });
      }
      return respond(channel());
    })
  );
  useSessionStore.setState({
    token: "t",
    channels: [],
    channelKinds: [],
    agents: [agent("a1", "Octo", true), agent("a2", "Quiet", false)],
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const show = () => render(<ChannelsPage onToggleSidebar={() => {}} />);

describe("ChannelsPage", () => {
  it("shows an app as one Channel, under the name its person gave it", async () => {
    channels = [channel(), channel({ id: "c2", name: "My phone", state: "signed_out" })];
    show();
    const own = within(await screen.findByRole("region", { name: "Farspeaker" }));
    expect(own.getByText("connected")).toBeTruthy();
    expect(own.getByText("No messages yet").textContent).toBe("No messages yet");
    const renamed = within(screen.getByRole("region", { name: "My phone" }));
    expect(renamed.getByText(/Farspeaker ·/)).toBeTruthy();
    expect(renamed.getByText("Sign in again from the app to use it.")).toBeTruthy();
  });

  it("renames it and changes its Agents, keeping what it had", async () => {
    channels = [channel()];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Edit Farspeaker" }));
    const form = within(screen.getByRole("dialog"));
    const save = form.getByRole("button", { name: "Save" }) as HTMLButtonElement;
    const octo = form.getByRole("checkbox", { name: /Octo.*Past work can be read/ });
    fireEvent.click(octo);
    expect(save.disabled).toBe(true);
    fireEvent.click(octo);
    fireEvent.click(form.getByRole("checkbox", { name: /Quiet.*Past work is private/ }));
    fireEvent.change(form.getByLabelText("Name"), { target: { value: " " } });
    expect(save.disabled).toBe(true);
    fireEvent.change(form.getByLabelText("Name"), { target: { value: " My phone " } });
    fireEvent.click(save);
    await waitFor(() =>
      expect(calls).toEqual([
        {
          path: "/api/channels/c1",
          method: "PUT",
          body: { name: "My phone", agents: ["a1", "a2"] },
        },
      ])
    );
  });

  it("says when an app cannot tell what an Agent is for, and takes the words there", async () => {
    channels = [channel({ agents: [{ id: "a1", name: "Octo", description: "", may_read: true }] })];
    show();
    expect(await screen.findByText(/No description, so a connected app cannot tell/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Describe Octo" }));
    fireEvent.change(screen.getByLabelText("What Octo is for"), {
      target: { value: "  Builds and runs Octopus " },
    });
    refuse = "Octopus is being updated.";
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect((await screen.findByRole("alert")).textContent).toBe(refuse);

    refuse = null;
    calls = [];
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Builds and runs Octopus")).toBeTruthy();
    expect(calls).toEqual([
      { path: "/api/agents/a1", method: "PATCH", body: { description: "Builds and runs Octopus" } },
    ]);
    expect(screen.queryByText(/No description/)).toBeNull();
    expect(useSessionStore.getState().agents[0].description).toBe("Builds and runs Octopus");
    expect(screen.getByRole("button", { name: "Change what Octo is for" })).toBeTruthy();
  });

  it("keeps the form and says why when the server refuses", async () => {
    channels = [channel()];
    refuse = "A Channel needs a name.";
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Edit Farspeaker" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect((await screen.findByRole("alert")).textContent).toBe(refuse);
    expect((screen.getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("says in the open how a tool that signs in from its own side is connected", async () => {
    show();
    const how = within(await screen.findByRole("region", { name: "Connect Farspeaker" }));
    expect(how.getByLabelText("Address").textContent).toBe("https://octo.example/channels/far");
    expect(how.getByRole("heading", { name: "Nearspeaker" })).toBeTruthy();
    expect(how.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "Open Friends.",
      "Paste the address.",
      "Open Neighbours.",
      "Sign in here.",
    ]);
    expect(screen.queryByRole("region", { name: "Connect Pigeon" })).toBeNull();

    expect(screen.getByRole("button", { name: "Connect Pigeon" })).toBeTruthy();

    // Connected: the steps fold away, the address stays.
    channels = [channel()];
    await act(refreshChannels);
    expect(how.queryByRole("listitem")).toBeNull();
    expect(how.getByLabelText("Address")).toBeTruthy();
    fireEvent.click(how.getByRole("button", { name: "How to connect" }));
    expect(how.getAllByRole("listitem")).toHaveLength(4);
  });

  it("asks for a tool's fields and Agents, then pairs, and says when that is done", async () => {
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Connect Pigeon" }));
    const token = screen.getByLabelText("Loft token") as HTMLInputElement;
    expect(token.type).toBe("password");
    fireEvent.change(token, { target: { value: " s3cret " } });
    const connect = screen.getByRole("button", { name: "Connect" }) as HTMLButtonElement;
    expect(connect.disabled, "no Agent chosen").toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: /Octo/ }));
    channels = [loft({ state: "unpaired" })];
    fireEvent.click(connect);
    expect((await screen.findByLabelText("Pairing code")).textContent).toBe("coo-coo");
    expect(calls[0]).toEqual({
      path: "/api/channels",
      method: "POST",
      body: { kind: "pigeon", agents: ["a1"], fields: { token: "s3cret" } },
    });
    const link = screen.getByRole("link", { name: "Open Pigeon with the code" });
    expect(link.getAttribute("href")).toBe("https://pigeon.example/?start=coo-coo");

    // The server's news arrives through the store (`channels_changed`).
    act(() => useSessionStore.setState({ channels: [loft()] }));
    expect(screen.getByText("You can message your Agents from Pigeon now.")).toBeTruthy();
    expect(screen.queryByLabelText("Pairing code")).toBeNull();
  });

  it("pairs again without taking the old pairing for the new one", async () => {
    channels = [loft()];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Pair again" }));
    expect((await screen.findByLabelText("Pairing code")).textContent).toBe("coo-coo");
    expect(calls[0].path).toBe("/api/channels/x1/pairing");
  });

  it("says what is wrong with each Channel", async () => {
    channels = [
      loft({ id: "1", name: "Broken", state: "error", error: "The loft is empty." }),
      channel({ id: "2", name: "Away", state: "signed_out" }),
      loft({ id: "3", name: "Busy", strangers: 2 }),
    ];
    show();
    expect(await screen.findByText("The loft is empty.")).toBeTruthy();
    expect(screen.getByText("not working")).toBeTruthy();
    expect(
      screen.getByText("2 messages from people it does not know got no answer.")
    ).toBeTruthy();
    // One that signs in from its own side has no code to send.
    expect(screen.getAllByRole("button", { name: /^Pair/ })).toHaveLength(2);
  });

  it("disconnects only once confirmed, and says why when it could not", async () => {
    channels = [loft()];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect Pigeon" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(calls).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Disconnect Pigeon" }));
    const sure = within(screen.getByRole("dialog"));
    refuse = "Octopus is being updated.";
    fireEvent.click(sure.getByRole("button", { name: "Disconnect" }));
    expect((await sure.findByRole("alert")).textContent).toBe(refuse);
    refuse = null;
    channels = [];
    fireEvent.click(sure.getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(calls.map((c) => [c.method, c.path])).toEqual([
      ["DELETE", "/api/channels/x1"],
      ["DELETE", "/api/channels/x1"],
    ]);
    expect(screen.getByText("Nothing outside Octopus reaches your Agents yet.")).toBeTruthy();
  });

  it("before the install has an account, says why no app can sign in, and where to make one (interaction-review.md §2.10)", async () => {
    noAccount = true;
    show();
    expect((await screen.findByText(/this install has no\s+accounts yet/)).textContent).toContain("signing in to your account");
    fireEvent.click(screen.getByRole("button", { name: "Create an account" }));
    expect(useSessionStore.getState().mainView).toBe("account");
  });
});
