/**
 * The Connectors page's typed-credentials flow (endlexapi-connector.md §3):
 * a `fields` kind connects through a form, not a sign-in popup; a secret is
 * a password input and is never prefilled; replacing the credentials of an
 * installation leaves an empty secret to keep the stored one.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { ConnectorsPage } from "./ConnectorsPage";
import { useSessionStore } from "../stores/sessionStore";
import type { ConnectorCatalogEntry, ConnectorInstallationInfo } from "../api";

const endlexapi: ConnectorCatalogEntry = {
  kind: "endlexapi",
  display_name: "EndlexAPI",
  category: "developer",
  allows_multiple: true,
  available: true,
  scopes: [],
  custom: false,
  setup_url: null,
  setup_steps: ["Create a service token."],
  auth: "fields",
  credential_fields: [
    { name: "base_url", label: "Console URL", secret: false, default: "https://api.endlex.ai", url: true, help: null },
    { name: "client_id", label: "Client ID", secret: false, default: null, url: false, help: null },
    { name: "client_secret", label: "Client Secret", secret: true, default: null, url: false, help: null },
  ],
  actions: [{ name: "switch", description: "Switch", confirm: true }],
};

const installed: ConnectorInstallationInfo = {
  id: "inst1",
  kind: "endlexapi",
  label: "api.endlex.ai",
  auth_type: "api_key",
  external_account_id: "api.endlex.ai/cid",
  scopes: [],
  needs_reconnect: true,
  token_expires_at: null,
  last_refresh_error_code: "credentials_refused",
  created_at: "2026-12-05T00:00:00Z",
};

type Call = { url: string; method: string; body: unknown };
let calls: Call[];
let installations: ConnectorInstallationInfo[];

function respond(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  calls = [];
  installations = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const u = String(url);
      const method = init?.method ?? "GET";
      calls.push({ url: u, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      if (u.endsWith("/api/connectors/catalog")) return respond([endlexapi]);
      if (u.endsWith("/api/connectors") && method === "GET") return respond(installations);
      if (u.endsWith("/api/connectors/install")) {
        const b = calls[calls.length - 1].body as { fields: Record<string, string> };
        if (b.fields.client_secret === "bad")
          return respond({ detail: "could not verify the credentials: not admitted" }, 400);
        installations = [{ ...installed, needs_reconnect: false }];
        return respond(installations[0], 201);
      }
      if (u.endsWith("/api/connectors/inst1/fields") && method === "GET")
        return respond({ fields: { base_url: "https://api.endlex.ai", client_id: "cid" } });
      if (u.endsWith("/api/connectors/inst1/fields") && method === "PUT")
        return respond({ ...installed, needs_reconnect: false });
      return respond({}, 404);
    })
  );
  useSessionStore.setState({ token: "tok", connectorCatalog: [], connectorInstallations: [] });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a connector with typed credentials", () => {
  it("connects through a form with the secret as a password", async () => {
    render(<ConnectorsPage onToggleSidebar={() => {}} />);
    fireEvent.click(screen.getByText("+ New Connector"));
    fireEvent.click(await screen.findByRole("button", { name: "Connect" }));

    expect(screen.getByText("Create a service token.")).toBeTruthy();
    const url = screen.getByLabelText("Console URL") as HTMLInputElement;
    expect(url.value).toBe("https://api.endlex.ai");
    const secret = screen.getByLabelText("Client Secret") as HTMLInputElement;
    expect(secret.type).toBe("password");

    const save = document.querySelector(".btn-connector-save-fields") as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: " cid " } });
    fireEvent.change(secret, { target: { value: "bad" } });
    fireEvent.click(save);
    expect(await screen.findByText(/not admitted/)).toBeTruthy();

    fireEvent.change(secret, { target: { value: "good" } });
    fireEvent.click(save);
    await waitFor(() =>
      expect(useSessionStore.getState().connectorInstallations.map((i) => i.id)).toEqual(["inst1"])
    );
    const install = calls.filter((c) => c.url.endsWith("/install")).pop()!;
    expect(install.body).toEqual({
      kind: "endlexapi",
      fields: { base_url: "https://api.endlex.ai", client_id: "cid", client_secret: "good" },
      label: null,
    });
    // Never the OAuth popup.
    expect(calls.some((c) => c.url.includes("/oauth/start"))).toBe(false);
  });

  it("replaces credentials, keeping an empty secret", async () => {
    installations = [installed];
    render(<ConnectorsPage onToggleSidebar={() => {}} />);
    fireEvent.click(await screen.findByText("Reconnect →"));

    const id = (await screen.findByLabelText("Client ID")) as HTMLInputElement;
    await waitFor(() => expect(id.value).toBe("cid"));
    const secret = screen.getByLabelText("Client Secret") as HTMLInputElement;
    expect(secret.value).toBe("");
    expect(secret.placeholder).toMatch(/keep the stored one/);

    fireEvent.click(document.querySelector(".btn-connector-save-fields")!);
    await waitFor(() =>
      expect(useSessionStore.getState().connectorInstallations[0].needs_reconnect).toBe(false)
    );
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.body).toEqual({
      fields: { base_url: "https://api.endlex.ai", client_id: "cid" },
    });
  });
});
