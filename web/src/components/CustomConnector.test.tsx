/**
 * Custom Connectors (plugins.md §2, §8): the form asks for an address and then
 * only for what the server says it wants; a Connector's tools and Agents are
 * shown once it is connected, and each change is kept as it is made.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { ConnectorsPage } from "./ConnectorsPage";
import { useSessionStore, type Agent } from "../stores/sessionStore";
import type { ConnectorInstallationInfo, McpConnectorAddResponse } from "../api";

const lamp: ConnectorInstallationInfo = {
  id: "lamp01",
  kind: "mcp",
  label: "Lamp House",
  auth_type: "oauth",
  external_account_id: null,
  scopes: [],
  needs_reconnect: false,
  token_expires_at: null,
  last_refresh_error_code: null,
  created_at: "2026-12-11T00:00:00Z",
  server: { url: "https://lamp.example/mcp", auth: "oauth", tools: 2, off: 0 },
};

const agents = [
  { id: "a1", name: "Octo", avatar: "🐙", archived: false },
  { id: "a2", name: "Weber", avatar: "🦊", archived: false },
] as unknown as Agent[];

type Call = { url: string; method: string; body: Record<string, unknown> | null };
let calls: Call[];
let installed: ConnectorInstallationInfo[];
let answers: (McpConnectorAddResponse | { detail: string })[];
let status: { status: string; installation_id?: string; message?: string };
let off: string[];
let refuse: string | null;

const respond = (body: unknown, code = 200) =>
  new Response(body === null ? null : JSON.stringify(body), {
    status: code,
    headers: { "Content-Type": "application/json" },
  });

const toolset = () => ({
  url: lamp.server!.url,
  tools: [
    { name: "lamp_get", title: null, description: "The lamp's colour.", reads: true, on: !off.includes("lamp_get") },
    { name: "lamp_set", title: null, description: "Set the lamp.", reads: false, on: !off.includes("lamp_set") },
  ],
});

beforeEach(() => {
  calls = [];
  installed = [];
  answers = [];
  off = [];
  refuse = null;
  status = { status: "pending" };
  vi.stubGlobal("open", vi.fn());
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      const method = init?.method ?? "GET";
      const body = init?.body ? JSON.parse(String(init.body)) : null;
      calls.push({ url: path, method, body });
      if (path === "/api/connectors/catalog") return respond([]);
      if (path === "/api/connectors") return respond(installed);
      if (path === "/api/connectors/mcp" || path.endsWith("/mcp/sign-in")) {
        const next = answers.shift()!;
        return "detail" in next ? respond(next, 400) : respond(next);
      }
      if (path.startsWith("/api/connectors/oauth/status/")) return respond(status);
      if (path === "/api/connectors/oauth/cancel") return respond(null, 204);
      if (path.endsWith("/mcp/tools") && method === "GET") return respond(toolset());
      if (path.endsWith("/mcp/check")) return respond(toolset());
      if (path.endsWith("/mcp/tools") && method === "PUT") {
        if (refuse) return respond({ detail: refuse }, 400);
        off = body.off;
        return respond({ ...lamp, server: { ...lamp.server!, tools: 2 - off.length, off: off.length } });
      }
      if (path === "/api/agents/a1/connectors") return respond({ installation_ids: ["lamp01"] });
      if (path === "/api/agents/a2/connectors") return respond({ installation_ids: [] });
      if (path.startsWith("/api/agents/") && method === "PATCH") return respond(null, 204);
      if (path === "/api/connectors/lamp01" && method === "PATCH")
        return respond({ ...lamp, label: body.label });
      return respond({}, 404);
    })
  );
  useSessionStore.setState({
    token: "tok", agents, connectorCatalog: [], connectorInstallations: [],
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const given = () => calls.filter((c) => c.method === "POST" && /\/mcp(\/sign-in)?$/.test(c.url));
const connect = () => screen.getByRole("button", { name: "Connect" }) as HTMLButtonElement;

function openForm() {
  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByText("+ New Connector"));
  fireEvent.click(screen.getByText("Add custom Connector"));
}

describe("adding a custom Connector", () => {
  it("needs an address and nothing else, and then shows what it brings", async () => {
    openForm();
    expect(connect().disabled).toBe(true);
    expect(screen.queryByLabelText("Key")).toBeNull();
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: " https://lamp.example/mcp " } });
    answers = [{ installation: lamp }];
    installed = [lamp];
    fireEvent.click(connect());
    expect(await screen.findByText("lamp_set")).toBeTruthy();
    expect(given()[0].body).toEqual({
      url: "https://lamp.example/mcp", label: null, key: null, client_id: null, client_secret: null,
    });
    expect(window.open).not.toHaveBeenCalled();
    expect(screen.getByText("2 of 2 on")).toBeTruthy();
  });

  it("goes to the server's sign-in and waits there for the person", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    openForm();
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: lamp.server!.url } });
    answers = [{ login_id: "L1", authorize_url: "https://lamp.example/authorize?x=1" }];
    fireEvent.click(connect());
    const link = (await screen.findByText("Open the sign-in page")) as HTMLAnchorElement;
    // A browser that blocked the tab still has a way there.
    expect(link.href).toBe("https://lamp.example/authorize?x=1");
    expect(window.open).toHaveBeenCalledWith(link.href, "_blank", "noopener,noreferrer");
    status = { status: "success", installation_id: "lamp01" };
    installed = [lamp];
    await act(async () => void (await vi.advanceTimersByTimeAsync(1600)));
    expect(await screen.findByText("Agents that can use it")).toBeTruthy();
  });

  it("says why a sign-in failed, and lets it be tried again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    openForm();
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: lamp.server!.url } });
    answers = [{ login_id: "L1", authorize_url: "https://lamp.example/authorize" }];
    fireEvent.click(connect());
    await screen.findByText("Open the sign-in page");
    status = { status: "error", message: "The sign-in was not completed (access_denied)." };
    await act(async () => void (await vi.advanceTimersByTimeAsync(1600)));
    expect((await screen.findByRole("alert")).textContent).toMatch(/access_denied/);
    expect(connect().disabled).toBe(false);
    expect((screen.getByLabelText("Address") as HTMLInputElement).value).toBe(lamp.server!.url);
  });

  it("gives up the sign-in when it is closed", async () => {
    openForm();
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: lamp.server!.url } });
    answers = [{ login_id: "L1", authorize_url: "https://lamp.example/authorize" }];
    fireEvent.click(connect());
    await screen.findByText("Open the sign-in page");
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    await waitFor(() =>
      expect(calls.some((c) => c.url.endsWith("/oauth/cancel") && c.body?.login_id === "L1")).toBe(true)
    );
  });

  it("asks for a key when the server wants one", async () => {
    openForm();
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: lamp.server!.url } });
    answers = [{ needs: "key" }, { detail: "The server did not accept that key." }];
    fireEvent.click(connect());
    const key = (await screen.findByLabelText("Key")) as HTMLInputElement;
    expect(key.type).toBe("password");
    expect(connect().disabled).toBe(true);
    fireEvent.change(key, { target: { value: "k-1" } });
    fireEvent.click(connect());
    expect((await screen.findByRole("alert")).textContent).toBe("The server did not accept that key.");
    expect(given()[1].body).toMatchObject({ key: "k-1" });
  });

  it("asks for a client made by hand, and shows what to register", async () => {
    openForm();
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: lamp.server!.url } });
    const redirect = "https://octo.example/api/connectors/oauth/callback";
    answers = [{ needs: "client", redirect_uri: redirect }, { detail: "no" }];
    fireEvent.click(connect());
    expect(await screen.findByText(redirect)).toBeTruthy();
    expect(connect().disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "c-1" } });
    fireEvent.click(connect());
    await screen.findByRole("alert");
    expect(given()[1].body).toMatchObject({ client_id: "c-1", client_secret: "", key: null });
  });
});

describe("a custom Connector that is connected", () => {
  const manage = async () => {
    installed = [lamp];
    render(<ConnectorsPage onToggleSidebar={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: "The tools and Agents of Lamp House" }));
    await screen.findByText("lamp_set");
  };
  const box = (name: RegExp) => screen.getByRole("checkbox", { name }) as HTMLInputElement;

  it("says where it is and how much it brings", async () => {
    installed = [{ ...lamp, server: { ...lamp.server!, tools: 1, off: 1 } }];
    render(<ConnectorsPage onToggleSidebar={() => {}} />);
    const card = (await screen.findByText("Lamp House")).closest(".connector-item")!;
    expect(card.querySelector(".connector-kind")!.textContent).toBe("lamp.example · 1 tool, 1 off");
  });

  it("switches a tool off at once, and back if that was refused", async () => {
    await manage();
    fireEvent.click(box(/lamp_set/));
    await waitFor(() => expect(screen.getByText("1 of 2 on")).toBeTruthy());
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ off: ["lamp_set"] });
    await waitFor(() =>
      expect(useSessionStore.getState().connectorInstallations[0].server?.off).toBe(1)
    );
    refuse = "connectors are not initialized";
    fireEvent.click(box(/lamp_get/));
    expect((await screen.findByRole("alert")).textContent).toBe(refuse);
    expect(box(/lamp_get/).checked).toBe(true);
  });

  it("gives it to an Agent", async () => {
    await manage();
    await waitFor(() => expect(box(/Octo/).checked).toBe(true));
    expect(box(/Weber/).checked).toBe(false);
    fireEvent.click(box(/Weber/));
    // At once: a box that waits for the server reads as one that did nothing.
    expect(box(/Weber/).checked).toBe(true);
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    expect(calls.find((c) => c.method === "PATCH")).toEqual({
      url: "/api/agents/a2/connectors/lamp01", method: "PATCH", body: { enabled: true },
    });
  });

  it("is renamed, and never to nothing", async () => {
    await manage();
    const name = screen.getByLabelText("Name") as HTMLInputElement;
    fireEvent.change(name, { target: { value: " Bedroom " } });
    fireEvent.blur(name);
    await waitFor(() =>
      expect(useSessionStore.getState().connectorInstallations[0].label).toBe("Bedroom")
    );
    fireEvent.change(name, { target: { value: "  " } });
    fireEvent.blur(name);
    await waitFor(() => expect(name.value).toBe("Bedroom"));
    expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(1);
  });

  it("is signed in again in place", async () => {
    installed = [{ ...lamp, needs_reconnect: true }];
    render(<ConnectorsPage onToggleSidebar={() => {}} />);
    fireEvent.click(await screen.findByText("Reconnect →"));
    expect(screen.getByText("Reconnect Lamp House")).toBeTruthy();
    expect(screen.queryByLabelText("Address")).toBeNull();
    answers = [{ installation: lamp }];
    installed = [lamp];
    fireEvent.click(connect());
    await screen.findByText("lamp_set");
    expect(given()[0].url).toBe("/api/connectors/lamp01/mcp/sign-in");
  });
});
