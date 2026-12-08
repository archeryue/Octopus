/**
 * The app beside the conversation (apps-in-the-conversation.md §5): the
 * split, the header's actions, how an open app is moved to a new page, and
 * the message protocol — accepted only from the frame it mounted.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { ConversationSplit } from "./AppPanel";
import { appTargetUrl } from "../api/applications";
import { MSG } from "../lib/appLink";
import { PANEL_MIN_PX, usePanelStore } from "../stores/panelStore";
import { useSessionStore, type Application } from "../stores/sessionStore";

const app = (o: Partial<Application> = {}) =>
  ({
    id: "a1",
    name: "Sapphire",
    icon: "💠",
    icon_src: null,
    status: "ready",
    archived: false,
    error: null,
    last_built_at: "2026-11-30T00:00:00Z",
    ...o,
  }) as unknown as Application;

const A = { app: "a1", target: "#/note/a", title: "Note A" };
const B = { app: "a1", target: "#/note/b", title: "Note B" };

function manifest(navigate: "hash" | "message" | null) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ links: [], navigate }), { status: 200 }))
  );
}

function renderSplit() {
  return render(
    <ConversationSplit>
      <div data-testid="chat">chat</div>
    </ConversationSplit>
  );
}

const frame = () => screen.getByTitle("Sapphire") as HTMLIFrameElement;
const post = (data: unknown, source: MessageEventSource | null = frame().contentWindow) =>
  act(() => {
    window.dispatchEvent(
      new MessageEvent("message", { data, origin: window.location.origin, source })
    );
  });

beforeEach(() => {
  useSessionStore.setState({
    token: "tok",
    activeSessionId: "s1",
    applications: [app(), app({ id: "a2", name: "Board" })],
    mainView: "chat",
    activeApplicationId: null,
  });
  usePanelStore.setState({ panels: {}, width: 480 });
  manifest(null);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("ConversationSplit", () => {
  it("is just the chat while the session has no panel", () => {
    renderSplit();
    expect(screen.getByTestId("chat")).toBeInTheDocument();
    expect(screen.queryByTestId("app-panel")).toBeNull();
    expect(screen.queryByRole("separator")).toBeNull();
  });

  it("shows the session's app at the link's page, at the remembered width", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    expect(screen.getByTestId("app-panel").style.width).toBe("480px");
    expect(frame().getAttribute("src")).toBe(appTargetUrl("a1", "#/note/a"));
    expect(screen.getByTestId("app-panel")).toHaveTextContent("Note A");
    expect(screen.getByRole("button", { name: "Back" })).toBeDisabled();
  });

  it("is another session's panel when the session changes", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    act(() => useSessionStore.setState({ activeSessionId: "s2" }));
    expect(screen.queryByTestId("app-panel")).toBeNull();
    act(() => useSessionStore.setState({ activeSessionId: "s1" }));
    expect(screen.getByTestId("app-panel")).toBeInTheDocument();
  });

  it("goes back, opens full width at the page, and closes", () => {
    usePanelStore.getState().open("s1", A);
    usePanelStore.getState().open("s1", B);
    renderSplit();
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("app-panel")).toHaveTextContent("Note A");
    fireEvent.click(screen.getByRole("button", { name: "Open full width" }));
    expect(useSessionStore.getState()).toMatchObject({
      mainView: "application",
      activeApplicationTarget: "#/note/a",
    });
    fireEvent.click(screen.getByRole("button", { name: "Close the panel" }));
    expect(screen.queryByTestId("app-panel")).toBeNull();
  });

  it("resizes from the keyboard, never past a column's minimum", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    const handle = screen.getByRole("separator");
    fireEvent.keyDown(handle, { key: "ArrowLeft" });
    expect(usePanelStore.getState().width).toBe(512);
    for (let i = 0; i < 10; i++) fireEvent.keyDown(handle, { key: "ArrowRight" });
    expect(usePanelStore.getState().width).toBe(PANEL_MIN_PX);
  });

  it("says so, rather than showing a frame, for an app that is building or gone", () => {
    useSessionStore.setState({ applications: [app({ status: "building" } as Partial<Application>)] });
    usePanelStore.getState().open("s1", A);
    const { rerender } = renderSplit();
    expect(screen.getByTestId("app-panel")).toHaveTextContent("is being built");
    act(() => useSessionStore.setState({ applications: [] }));
    rerender(
      <ConversationSplit>
        <div />
      </ConversationSplit>
    );
    expect(screen.getByTestId("app-panel")).toHaveTextContent("no longer available");
    expect(screen.getByRole("button", { name: "Open full width" })).toBeDisabled();
  });
});

describe("moving an open app to another page", () => {
  it("reloads the frame at the new page when the app declares no way to move", async () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    act(() => usePanelStore.getState().open("s1", B));
    await waitFor(() => expect(frame().getAttribute("src")).toBe(appTargetUrl("a1", "#/note/b", 1)));
  });

  it("waits for the manifest before moving, so an app opened quickly is not reloaded", async () => {
    // The frame and the manifest load together; a second link can come first.
    let land!: (r: Response) => void;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => (land = resolve))));
    usePanelStore.getState().open("s1", A);
    renderSplit();
    const before = frame().getAttribute("src");
    const posted = vi.spyOn(frame().contentWindow!, "postMessage");
    await waitFor(() => expect(fetch).toHaveBeenCalled());

    act(() => usePanelStore.getState().open("s1", B));
    expect(frame().getAttribute("src")).toBe(before);
    expect(posted).not.toHaveBeenCalled();

    await act(async () => land(new Response(JSON.stringify({ links: [], navigate: "message" }), { status: 200 })));
    await waitFor(() =>
      expect(posted).toHaveBeenCalledWith({ type: MSG.navigate, target: "#/note/b" }, window.location.origin)
    );
    expect(posted).toHaveBeenCalledTimes(1);
    expect(frame().getAttribute("src")).toBe(before);
  });

  it("posts the page to an app that navigates by message, without reloading", async () => {
    manifest("message");
    usePanelStore.getState().open("s1", A);
    renderSplit();
    const before = frame().getAttribute("src");
    const posted = vi.spyOn(frame().contentWindow!, "postMessage");
    await act(async () => {
      await Promise.resolve();
    });
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await act(async () => {}); // the manifest lands
    act(() => usePanelStore.getState().open("s1", B));
    expect(posted).toHaveBeenCalledWith({ type: MSG.navigate, target: "#/note/b" }, window.location.origin);
    expect(frame().getAttribute("src")).toBe(before);
  });

  it("is another document for another app", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    act(() => usePanelStore.getState().open("s1", { app: "a2", target: "", title: "Board" }));
    expect((screen.getByTitle("Board") as HTMLIFrameElement).getAttribute("src")).toBe(
      appTargetUrl("a2", "")
    );
  });
});

describe("what the app says", () => {
  it("updates the page shown when the app moves itself, without moving it back", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    const src = frame().getAttribute("src");
    post({ type: MSG.location, target: "#/note/c", title: "Note C" });
    expect(screen.getByTestId("app-panel")).toHaveTextContent("Note C");
    expect(usePanelStore.getState().panels.s1.at(-1)?.target).toBe("#/note/c");
    expect(frame().getAttribute("src")).toBe(src);
  });

  it("opens a page — in the panel, or full width when it asks", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    post({ type: MSG.open, app: "a2", target: "#/card/1" });
    expect(usePanelStore.getState().panels.s1.at(-1)).toMatchObject({
      app: "a2",
      target: "#/card/1",
      title: "Board",
    });
    post({ type: MSG.open, target: "#/x", mode: "full" }, (screen.getByTitle("Board") as HTMLIFrameElement).contentWindow);
    expect(useSessionStore.getState()).toMatchObject({
      mainView: "application",
      activeApplicationId: "a2",
      activeApplicationTarget: "#/x",
    });
  });

  it("opens a conversation the app names — only one the server shows this account", async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        seen.push(url);
        if (url.endsWith("/api/sessions/theirs")) return new Response("{}", { status: 404 });
        if (url.includes("/manifest")) return new Response(JSON.stringify({ links: [], navigate: null }));
        if (url.endsWith("/bg-tasks")) return new Response("[]");
        return new Response(JSON.stringify({ id: "s2", name: "Q3", messages: [] }));
      })
    );
    useSessionStore.setState({ sessions: [] });
    usePanelStore.getState().open("s1", A);
    renderSplit();

    post({ type: MSG.session, session_id: "theirs" });
    await waitFor(() => expect(seen.some((u) => u.endsWith("/api/sessions/theirs"))).toBe(true));
    expect(useSessionStore.getState().activeSessionId).toBe("s1");

    post({ type: MSG.session, session_id: "s2" });
    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe("s2"));
  });

  it("is ignored from anywhere but its frame, and for apps that are not live", () => {
    usePanelStore.getState().open("s1", A);
    renderSplit();
    post({ type: MSG.location, target: "#/spoofed", title: "Spoofed" }, window);
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: MSG.location, target: "#/x", title: "X" },
          origin: "https://elsewhere.example",
          source: frame().contentWindow,
        })
      );
    });
    post({ type: MSG.open, app: "nope", target: "" });
    expect(usePanelStore.getState().panels.s1).toHaveLength(1);
    expect(usePanelStore.getState().panels.s1[0].target).toBe("#/note/a");
  });
});
