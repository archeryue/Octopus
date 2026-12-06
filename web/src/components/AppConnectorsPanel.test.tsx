/**
 * Which connectors an application may use (endlexapi-connector.md §6): only
 * kinds with actions are offered, and a toggle saves the whole set at once.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { AppConnectorsPanel } from "./AppConnectorsPanel";
import { useSessionStore } from "../stores/sessionStore";
import type { ConnectorCatalogEntry, ConnectorInstallationInfo } from "../api";

function entry(kind: string, actions: ConnectorCatalogEntry["actions"]): ConnectorCatalogEntry {
  return {
    kind, display_name: kind, category: "x", allows_multiple: true, available: true,
    scopes: [], custom: false, setup_url: null, setup_steps: [], auth: "oauth",
    credential_fields: [], actions,
  };
}

function inst(id: string, kind: string, label: string): ConnectorInstallationInfo {
  return {
    id, kind, label, auth_type: "oauth", external_account_id: null, scopes: [],
    needs_reconnect: false, token_expires_at: null, last_refresh_error_code: null,
    created_at: "2026-12-05T00:00:00Z",
  };
}

let puts: unknown[];

beforeEach(() => {
  puts = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: unknown, init?: RequestInit) => {
      const body =
        init?.method === "PUT"
          ? JSON.parse(String(init.body))
          : { installation_ids: [] };
      if (init?.method === "PUT") puts.push(body);
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    })
  );
  useSessionStore.setState({
    token: "tok",
    connectorCatalog: [
      entry("endlexapi", [{ name: "deploy", description: "d", confirm: false }]),
      entry("github", []),
    ],
    connectorInstallations: [inst("e1", "endlexapi", "api.endlex.ai"), inst("g1", "github", "me")],
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("AppConnectorsPanel", () => {
  it("offers only kinds with actions, and saves a toggle", async () => {
    render(<AppConnectorsPanel appId="app1" />);
    fireEvent.click(document.querySelector(".btn-application-connectors")!);
    expect(screen.getByText("api.endlex.ai")).toBeTruthy();
    expect(screen.queryByText("me")).toBeNull();

    fireEvent.click(screen.getByLabelText("Let this app use api.endlex.ai"));
    await waitFor(() => expect(puts).toEqual([{ installation_ids: ["e1"] }]));
    expect(
      (screen.getByLabelText("Let this app use api.endlex.ai") as HTMLInputElement).checked
    ).toBe(true);
  });

  it("renders nothing when no connector has actions", () => {
    useSessionStore.setState({ connectorInstallations: [inst("g1", "github", "me")] });
    const { container } = render(<AppConnectorsPanel appId="app1" />);
    expect(container.innerHTML).toBe("");
  });
});
