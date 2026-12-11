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
import type { ChannelConnectionInfo, ChannelInfo, ChannelKindInfo } from "../api";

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

const connection = (o: Partial<ChannelConnectionInfo> = {}): ChannelConnectionInfo => ({
  id: "x1",
  kind: "pigeon",
  label: "My loft",
  state: "active",
  error: null,
  strangers: 0,
  created_at: "2026-12-01T00:00:00Z",
  last_message_at: null,
  ...o,
});

const channel = (o: Partial<ChannelInfo> = {}): ChannelInfo => ({
  id: "c1",
  name: "Personal",
  agents: [{ id: "a1", name: "Octo", description: "Runs Octopus", may_read: true }],
  connections: [],
  created_at: "2026-12-01T00:00:00Z",
  ...o,
});

const agent = (id: string, name: string, channels_may_read: boolean) =>
  ({ id, name, avatar: null, channels_may_read }) as unknown as Agent;

let channels: ChannelInfo[];
let calls: { path: string; method: string; body: unknown }[];
let refuse: string | null;

const respond = (body: unknown, status = 200) =>
  new Response(status === 204 ? null : JSON.stringify(body), { status });

beforeEach(() => {
  channels = [];
  calls = [];
  refuse = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      const method = init?.method ?? "GET";
      if (method === "GET") return respond({ channels, kinds: [signsIn, pairs] });
      calls.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      if (refuse) return respond({ detail: refuse }, 409);
      if (method === "DELETE") return respond(null, 204);
      if (path.endsWith("/connections") || path.endsWith("/pairing"))
        return respond({
          connection_id: "x1",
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
  it("makes a Channel of the chosen Agents, and says what each lets it read", async () => {
    show();
    fireEvent.click(screen.getByRole("button", { name: "New Channel" }));
    const form = within(screen.getByRole("dialog"));
    const create = form.getByRole("button", { name: "Create" }) as HTMLButtonElement;
    expect(create.disabled).toBe(true);
    expect(form.getByRole("checkbox", { name: /Quiet.*Past work is private/ })).toBeTruthy();
    fireEvent.change(form.getByLabelText("Name"), { target: { value: "  Work  " } });
    expect(create.disabled).toBe(true);
    fireEvent.click(form.getByRole("checkbox", { name: /Octo.*Past work can be read/ }));
    channels = [channel({ name: "Work" })];
    fireEvent.click(create);
    expect(await screen.findByRole("region", { name: "Work" })).toBeTruthy();
    expect(calls).toEqual([
      { path: "/api/channels", method: "POST", body: { name: "Work", agents: ["a1"] } },
    ]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("edits in place, keeping what it had", async () => {
    channels = [channel()];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Edit Personal" }));
    const form = within(screen.getByRole("dialog"));
    expect((form.getByLabelText("Name") as HTMLInputElement).value).toBe("Personal");
    fireEvent.click(form.getByRole("checkbox", { name: /Quiet/ }));
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(calls).toEqual([
        {
          path: "/api/channels/c1",
          method: "PUT",
          body: { name: "Personal", agents: ["a1", "a2"] },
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
    refuse = "There is already a Channel called Personal.";
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Edit Personal" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect((await screen.findByRole("alert")).textContent).toBe(refuse);
    expect((screen.getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("says in the open how a tool that signs in from its own side is connected", async () => {
    // Before there is any Channel: one can be made at sign-in.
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

    // Once, not on every Channel; a tool that is paired is connected from its card.
    channels = [channel(), channel({ id: "c2", name: "Work" })];
    await act(refreshChannels);
    expect(screen.getAllByLabelText("Address")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Farspeaker" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Pigeon" })).toHaveLength(2);

    // Connected: the steps fold away, the address stays.
    channels = [channel({ connections: [connection({ kind: "far", label: "Far" })] })];
    await act(refreshChannels);
    expect(how.queryByRole("listitem")).toBeNull();
    expect(how.getByLabelText("Address")).toBeTruthy();
    fireEvent.click(how.getByRole("button", { name: "How to connect" }));
    expect(how.getAllByRole("listitem")).toHaveLength(4);
  });

  it("asks for a tool's fields, then pairs, and says when the code has been used", async () => {
    channels = [channel()];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Pigeon" }));
    const token = screen.getByLabelText("Loft token") as HTMLInputElement;
    expect(token.type).toBe("password");
    fireEvent.change(token, { target: { value: " s3cret " } });
    channels = [channel({ connections: [connection({ state: "unpaired" })] })];
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    expect((await screen.findByLabelText("Pairing code")).textContent).toBe("coo-coo");
    expect(calls[0]).toEqual({
      path: "/api/channels/c1/connections",
      method: "POST",
      body: { kind: "pigeon", fields: { token: "s3cret" } },
    });
    const link = screen.getByRole("link", { name: "Open Pigeon with the code" });
    expect(link.getAttribute("href")).toBe("https://pigeon.example/?start=coo-coo");

    // The server's news arrives through the store (`channels_changed`).
    act(() =>
      useSessionStore.setState({ channels: [channel({ connections: [connection()] })] })
    );
    expect(screen.getByText("You can message your Agents from Pigeon now.")).toBeTruthy();
    expect(screen.queryByLabelText("Pairing code")).toBeNull();
  });

  it("pairs again without taking the old pairing for the new one", async () => {
    channels = [channel({ connections: [connection()] })];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Pair again" }));
    expect((await screen.findByLabelText("Pairing code")).textContent).toBe("coo-coo");
  });

  it("says what is wrong with each connection", async () => {
    channels = [
      channel({
        connections: [
          connection({ id: "1", label: "Broken", state: "error", error: "The loft is empty." }),
          connection({ id: "2", label: "Away", kind: "far", state: "signed_out" }),
          connection({ id: "3", label: "Busy", strangers: 2 }),
        ],
      }),
    ];
    show();
    expect(await screen.findByText("The loft is empty.")).toBeTruthy();
    expect(screen.getByText("not working")).toBeTruthy();
    expect(screen.getByText("Sign in again from the app to use it.")).toBeTruthy();
    expect(
      screen.getByText("2 messages from people it does not know got no answer.")
    ).toBeTruthy();
    // One that signs in from its own side has no code to send.
    expect(screen.getAllByRole("button", { name: /^Pair/ })).toHaveLength(2);
  });

  it("disconnects and deletes only once confirmed", async () => {
    channels = [channel({ connections: [connection()] })];
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect My loft" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(calls).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Disconnect My loft" }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" })
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Delete Personal" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(calls.map((c) => [c.method, c.path])).toEqual([
        ["DELETE", "/api/channels/connections/x1"],
        ["DELETE", "/api/channels/c1"],
      ])
    );
  });
});
