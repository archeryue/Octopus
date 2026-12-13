/**
 * Rotating the access token from Settings (token-rotation.md).
 *
 * The token is also the key every stored secret is encrypted with, so this is
 * one server-side operation — the dialog's job is to send it, say what
 * happened, and stay out of the way while the WebSocket hands this tab the
 * new token.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { BrowserSettings } from "./BrowserSettings";
import { useSessionStore } from "../stores/sessionStore";

let fetchMock: ReturnType<typeof vi.fn>;

/** The Account page's settings, on an install that still signs in with its
 *  token (the only time it can be changed). */
function openSettings() {
  return render(<BrowserSettings installToken />);
}

beforeEach(() => {
  useSessionStore.setState({ token: "old-token-1234" });
  fetchMock = vi.fn(
    async () =>
      new Response(
        JSON.stringify({
          env_files: ["/home/me/.env"],
          reencrypted: { credential_secrets: 2, connector_oauth_clients: 1 },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      )
  );
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("rotating the token", () => {
  it("sends the new token with the old one and reports what changed", async () => {
    openSettings();
    fireEvent.change(screen.getByPlaceholderText(/New token/i), {
      target: { value: "a-much-stronger-token" },
    });
    fireEvent.click(screen.getByRole("button", { name: /rotate/i }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([u]) =>
        String(u).endsWith("/api/auth/rotate")
      );
      expect(call).toBeTruthy();
      const init = call![1] as RequestInit;
      // Authenticated with the token being replaced — which is exactly who is
      // allowed to do this.
      expect((init.headers as Record<string, string>).Authorization).toBe(
        "Bearer old-token-1234"
      );
      expect(JSON.parse(init.body as string)).toEqual({
        new_token: "a-much-stronger-token",
        revoke_other_clients: false,
      });
    });

    // A rotation is never a silent success: it says how many secrets were
    // re-keyed and which file was written.
    await waitFor(() =>
      expect(screen.getByText(/3 stored secrets re-encrypted/)).toBeTruthy()
    );
    expect(screen.getByText(/\/home\/me\/\.env/)).toBeTruthy();
  });

  it("can revoke the other devices when the old token leaked", async () => {
    openSettings();
    fireEvent.change(screen.getByPlaceholderText(/New token/i), {
      target: { value: "a-much-stronger-token" },
    });
    fireEvent.click(screen.getByLabelText(/sign out other devices/i));
    fireEvent.click(screen.getByRole("button", { name: /rotate/i }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([u]) =>
        String(u).endsWith("/api/auth/rotate")
      );
      expect(JSON.parse((call![1] as RequestInit).body as string)).toEqual({
        new_token: "a-much-stronger-token",
        revoke_other_clients: true,
      });
    });
  });

  it("shows the server's refusal rather than pretending it worked", async () => {
    fetchMock.mockImplementation(
      async () =>
        new Response(
          JSON.stringify({ detail: "The new token must be at least 12 characters" }),
          { status: 400, headers: { "Content-Type": "application/json" } }
        )
    );
    openSettings();
    fireEvent.change(screen.getByPlaceholderText(/New token/i), {
      target: { value: "short" },
    });
    fireEvent.click(screen.getByRole("button", { name: /rotate/i }));

    await waitFor(() =>
      expect(
        screen.getByText(/must be at least 12 characters/)
      ).toBeTruthy()
    );
    // The client keeps the token it has; the server refused to change it.
    expect(useSessionStore.getState().token).toBe("old-token-1234");
  });

  it("won't send an empty token", () => {
    openSettings();
    expect(
      (screen.getByRole("button", { name: /rotate/i }) as HTMLButtonElement).disabled
    ).toBe(true);
  });
});

describe("the token on the Account page (interaction-review.md §2.11)", () => {
  it("is hidden until Show, and Copy says it copied", async () => {
    const writeText = vi.fn(async () => {});
    Object.assign(navigator, { clipboard: { writeText } });
    render(<BrowserSettings installToken={false} />);
    const value = document.querySelector(".token-value")!;
    expect(value.textContent).not.toContain("old-token-1234");
    expect(value.textContent).toMatch(/•+1234$/);
    fireEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(value.textContent).toBe("old-token-1234");
    fireEvent.click(screen.getByRole("button", { name: "Hide" }));
    expect(value.textContent).not.toContain("old-token");
    fireEvent.click(screen.getByRole("button", { name: /Copy/ }));
    expect(writeText).toHaveBeenCalledWith("old-token-1234");
    expect(await screen.findByText("Copied")).toBeTruthy();
  });

  it("offers changing the install token only while the install has no accounts", () => {
    render(<BrowserSettings installToken={false} />);
    expect(screen.queryByPlaceholderText(/New token/i)).toBeNull();
  });
});
