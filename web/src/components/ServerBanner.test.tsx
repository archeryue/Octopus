/**
 * The banner says where the install stands when that is anything but normal
 * (deploy-pipeline.md §6, §7.2, §7.3): a read-only copy, or a drain for a
 * release. On a normal install it renders nothing at all.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";

import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore } from "../stores/sessionStore";
import { ServerBanner } from "./ServerBanner";

function stubHealth(body: Record<string, unknown>) {
  const fetchMock = vi.fn(async (url: string) => {
    expect(String(url)).toBe(`${window.location.origin}/health`);
    return { ok: true, json: async () => body };
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const NORMAL = { status: "ok", sha: "6d6ba0b", release: "2026-11-28-6d6ba0b", passive: false, draining: false };

beforeEach(() => {
  useSessionStore.setState({ serverState: null, loadedRelease: "" });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("ServerBanner", () => {
  it("renders nothing on a normal install", async () => {
    const fetchMock = stubHealth(NORMAL);
    const { container } = render(<ServerBanner />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    await waitFor(() => expect(useSessionStore.getState().serverState).not.toBeNull());
    expect(container).toBeEmptyDOMElement();
  });

  it("says a passive copy is read-only, which release, and how old its data is", async () => {
    stubHealth({
      ...NORMAL,
      passive: true,
      release: "2026-11-20-a91f003",
      data_as_of: "2026-11-27T10:00:00+00:00",
    });
    render(<ServerBanner />);
    const banner = await screen.findByRole("status");
    expect(banner).toHaveTextContent("Read-only copy of release 2026-11-20-a91f003");
    expect(banner).toHaveTextContent(new Date("2026-11-27T10:00:00+00:00").toLocaleString());
    expect(banner).toHaveTextContent("Nothing runs here");
  });

  it("follows a drain as the socket reports it", async () => {
    stubHealth(NORMAL);
    render(<ServerBanner />);
    await waitFor(() => expect(useSessionStore.getState().serverState).not.toBeNull());
    expect(screen.queryByRole("status")).toBeNull();

    act(() => {
      handleWsMessage({ type: "server_state", passive: false, draining: true, release: NORMAL.release, data_as_of: null });
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Octopus is updating");

    act(() => {
      handleWsMessage({ type: "server_state", passive: false, draining: false, release: NORMAL.release, data_as_of: null });
    });
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  it("asks a tab left open across a release to reload", async () => {
    stubHealth(NORMAL);
    render(<ServerBanner />);
    await waitFor(() => expect(useSessionStore.getState().loadedRelease).toBe(NORMAL.release));
    // The socket reconnecting to the same release is nothing to say.
    act(() => {
      handleWsMessage({ type: "server_state", passive: false, draining: false, release: NORMAL.release, data_as_of: null });
    });
    expect(screen.queryByRole("status")).toBeNull();
    // It reconnects after a deploy, to a newer one.
    act(() => {
      handleWsMessage({ type: "server_state", passive: false, draining: false, release: "2026-12-12-f26eeaf", data_as_of: null });
    });
    const banner = await screen.findByRole("status");
    expect(banner).toHaveTextContent("Octopus has been updated");
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    screen.getByRole("button", { name: "Reload" }).click();
    expect(reload).toHaveBeenCalledOnce();
  });

  it("says a drain before it says an update", async () => {
    stubHealth(NORMAL);
    render(<ServerBanner />);
    await waitFor(() => expect(useSessionStore.getState().loadedRelease).toBe(NORMAL.release));
    act(() => {
      handleWsMessage({ type: "server_state", passive: false, draining: true, release: "2026-12-12-f26eeaf", data_as_of: null });
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Octopus is updating");
  });

  it("stays out of the way when the server does not answer", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network down"); }));
    const { container } = render(<ServerBanner />);
    await act(async () => { await Promise.resolve(); });
    expect(container).toBeEmptyDOMElement();
  });
});
