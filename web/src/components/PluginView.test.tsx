/**
 * A Connector's page in the conversation (mcp-apps-host.md §7): its person is
 * asked before it first shows, an Octopus without pages shows the call's text
 * alone, and a page whose Connector is gone keeps its place and says so.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import type { PluginViewInfo } from "../api/views";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore } from "../stores/sessionStore";
import { useViewStore } from "../stores/viewStore";
import { InlinePluginView } from "./PluginView";

const view: PluginViewInfo = {
  id: "v1",
  source: "connector:i1",
  from: "Higgsfield",
  tool: "generate_image",
  tool_name: "mcp__higgsfield_i1__generate_image",
  arguments: { prompt: "a lamp" },
  tool_use_id: "t1",
  height: 300,
  created_at: "2026-12-11T00:00:00Z",
};

let answer: { status: number; body: unknown };
let calls: { url: string; method: string; body: unknown }[];

beforeEach(() => {
  calls = [];
  answer = {
    status: 200,
    body: {
      ...view,
      frame_url: "https://pages.test/?page=x",
      html: "<p>hi</p>",
      allow: "",
      sandbox: { permissions: {}, csp: {} },
      prefers_border: true,
      result: { content: [] },
      tool_info: { name: "generate_image", inputSchema: {} },
      asks_first: true,
      trust: {},
    },
  };
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      private cb: (e: { isIntersecting: boolean }[]) => void;
      constructor(cb: (e: { isIntersecting: boolean }[]) => void) {
        this.cb = cb;
      }
      observe() {
        this.cb([{ isIntersecting: true }]);
      }
      disconnect() {}
    }
  );
  vi.stubGlobal("matchMedia", (q: string) => ({ matches: false, media: q }));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null });
      if (String(url).endsWith("/trust")) return new Response(JSON.stringify({ pages: true, send: false }));
      return new Response(JSON.stringify(answer.body), { status: answer.status });
    })
  );
  useSessionStore.setState({ token: "tok" });
  useViewStore.setState({ views: {}, shownOnce: {} });
  usePanelStore.setState({ panels: {} });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a Connector's page", () => {
  it("asks before it first shows, and remembers Always", async () => {
    render(<InlinePluginView sessionId="s1" view={view} />);
    expect(await screen.findByText(/Show Higgsfield's page here\?/)).toBeTruthy();
    expect(document.querySelector("iframe")).toBeNull();
    fireEvent.click(screen.getByText("Always allow"));
    await waitFor(() => expect(document.querySelector("iframe.plugin-page")).toBeTruthy());
    expect(calls.find((c) => c.url.endsWith("/api/views/v1/trust"))?.body).toEqual({ pages: true, send: false });
    const frame = document.querySelector("iframe.plugin-page")!;
    expect(frame.getAttribute("src")).toBe("https://pages.test/?page=x");
    expect(frame.getAttribute("sandbox")).toBe("allow-scripts allow-same-origin allow-forms");
    // Its height before anything loads: the last it asked for.
    expect((frame.closest('[style*="height"]') as HTMLElement).style.height).toBe("300px");
    expect(screen.getByText("Higgsfield")).toBeTruthy();
  });

  it("allowed once, it shows for that Connector in this tab only", async () => {
    render(<InlinePluginView sessionId="s1" view={view} />);
    fireEvent.click(await screen.findByText("Allow once"));
    await waitFor(() => expect(document.querySelector("iframe.plugin-page")).toBeTruthy());
    expect(calls.some((c) => c.url.endsWith("/trust"))).toBe(false);
    expect(useViewStore.getState().shownOnce).toEqual({ "connector:i1": true });
  });

  it("is not drawn at all where pages are not set up", async () => {
    answer = { status: 409, body: { detail: "Pages are not set up on this Octopus." } };
    const { container } = render(<InlinePluginView sessionId="s1" view={view} />);
    await waitFor(() => expect(calls.length).toBe(1));
    await waitFor(() => expect(container.innerHTML).toBe(""));
  });

  it("keeps its place when its Connector is gone", async () => {
    answer = { status: 410, body: { detail: "Its Connector is gone." } };
    render(<InlinePluginView sessionId="s1" view={view} />);
    expect(await screen.findByText(/Its Connector is gone/)).toBeTruthy();
  });

  it("an answer it cannot draw from is said in its place, and the rest of the page stays", async () => {
    // A server of another release, whose answer lacks what this page reads:
    // the page's own error, not a white Octopus.
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { frame_url: _gone, ...rest } = answer.body as Record<string, unknown>;
    answer = { status: 200, body: { ...rest, trust: { pages: true } } };
    render(
      <div>
        <p>the conversation</p>
        <InlinePluginView sessionId="s1" view={view} />
      </div>
    );
    expect(await screen.findByText("Higgsfield's page could not be shown.")).toBeTruthy();
    expect(screen.getByText("the conversation")).toBeTruthy();
    // Trying again, with the server answering properly now, draws the page.
    answer = { status: 200, body: { ...rest, frame_url: "https://pages.test/?page=x", trust: { pages: true } } };
    fireEvent.click(screen.getByText("Try again"));
    await waitFor(() => expect(document.querySelector("iframe.plugin-page")).toBeTruthy());
  });

  it("an Application's own page shows at once, without asking", async () => {
    answer = {
      status: 200,
      body: { ...(answer.body as object), source: "application:a1", from: "Notes", asks_first: false },
    };
    render(<InlinePluginView sessionId="s1" view={{ ...view, source: "application:a1", from: "Notes" }} />);
    await waitFor(() => expect(document.querySelector("iframe.plugin-page")).toBeTruthy());
    expect(screen.queryByText(/page here\?/)).toBeNull();
    expect(screen.getByText("Notes")).toBeTruthy();
    expect(calls.some((c) => c.url.endsWith("/trust"))).toBe(false);
  });

  it("says where it is while it is beside the chat", () => {
    usePanelStore.getState().open("s1", { app: "", target: "", title: "x", view: "v1" });
    render(<InlinePluginView sessionId="s1" view={view} />);
    expect(screen.getByText("Shown in the side panel.")).toBeTruthy();
    expect(calls).toEqual([]);
  });
});
