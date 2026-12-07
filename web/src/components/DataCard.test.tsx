/**
 * An app tool's card (app-tools-and-cards.md §6, §7): read from the call's
 * own result, drawn from a closed vocabulary, the same height in every
 * version, and live — a newer version in the store wins.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
import { cardHeight } from "./DataCard";
import type { AppCard, AppCardRecord, AppCardShape } from "../lib/appCard";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore, type Application, type Message } from "../stores/sessionStore";

const APP = {
  id: "a1",
  name: "Sapphire",
  icon: "💠",
  icon_src: null,
  status: "ready",
  archived: false,
  last_built_at: "2026-11-30T00:00:00Z",
} as unknown as Application;

const TOOL = "mcp__apps__sapphire__search_notes";
const call: Message = {
  role: "assistant",
  type: "tool_use",
  tool_name: TOOL,
  tool_use_id: "toolu_1",
  tool_input: { query: "octopus" },
};
const answer = (content: string): Message => ({
  role: "user",
  type: "tool_result",
  tool_use_id: "toolu_1",
  content,
});

const LIST: AppCard = {
  layout: "list",
  title: "Notes matching octopus",
  subtitle: "2 of 9",
  status: { label: "Done", tone: "ok" },
  items: [
    { title: "Roadmap", subtitle: "projects/roadmap.md", target: "#/note/roadmap.md" },
    { title: "Ideas" },
  ],
  actions: [
    { label: "Open search", open: "#/search/octopus" },
    { label: "Full", full: "#/search/octopus" },
    { label: "Summarize", send: "Summarize these two notes." },
  ],
};

function record(card: AppCard, shape: AppCardShape, extra: Partial<AppCardRecord> = {}): AppCardRecord {
  return {
    id: "c_1",
    app: "a1",
    session_id: "s1",
    tool: "search_notes",
    state: "ready",
    version: 1,
    card,
    shape,
    updated_at: "2026-12-05T00:00:00Z",
    ...extra,
  };
}

const LIST_SHAPE: AppCardShape = { layout: "list", rows: 2, fields: 0, actions: true };

function show(result?: Message, onSend?: (text: string) => void) {
  useSessionStore.setState({ messages: { s1: result ? [call, result] : [call] } });
  return render(<MessageBubble message={call} sessionId="s1" onSend={onSend} />);
}

function drawn(card: AppCard, shape: AppCardShape, extra: Partial<AppCardRecord> = {}) {
  return answer(JSON.stringify({ text: "…", card: record(card, shape, extra) }));
}

beforeEach(() => {
  useSessionStore.setState({ applications: [APP], cards: {}, mainView: "chat", activeApplicationId: null, token: "tok" });
  usePanelStore.setState({ panels: {} });
});
afterEach(cleanup);

describe("an app tool's card", () => {
  it("holds a header while the call runs", () => {
    show();
    const card = screen.getByTestId("app-data-card-pending");
    expect(card).toHaveTextContent("search notes");
    expect(card).toHaveTextContent("sapphire app");
    expect(screen.getByTestId("card-status")).toHaveAttribute("data-tone", "busy");
  });

  it("draws the list the app answered with, every reserved row, at the shape's height", () => {
    show(drawn(LIST, LIST_SHAPE));
    const card = screen.getByTestId("app-data-card");
    expect(card).toHaveAttribute("data-layout", "list");
    expect(card.style.height).toBe(`${cardHeight(LIST_SHAPE)}px`);
    expect(screen.getByTestId("card-title")).toHaveTextContent("Notes matching octopus");
    expect(screen.getByTestId("card-subtitle")).toHaveTextContent("2 of 9");
    expect(screen.getByTestId("card-status")).toHaveTextContent("Done");
    expect(screen.getAllByTestId("card-item")).toHaveLength(2);
    expect(screen.getAllByTestId("card-action").map((b) => b.textContent)).toEqual(["Open search", "Full", "Summarize"]);
  });

  it("hides nothing an app wrote as markup: it is text", () => {
    show(drawn({ ...LIST, title: "<img src=x onerror=alert(1)>" }, LIST_SHAPE));
    expect(screen.getByTestId("card-title").textContent).toBe("<img src=x onerror=alert(1)>");
    expect(screen.getByTestId("app-data-card").querySelector("img[src=x]")).toBeNull();
  });

  it("opens an item beside the chat, and full width on ⌘/Ctrl-click", () => {
    show(drawn(LIST, LIST_SHAPE));
    fireEvent.click(screen.getByText("Roadmap"));
    expect(usePanelStore.getState().panels.s1?.at(-1)).toMatchObject({ app: "a1", target: "#/note/roadmap.md", title: "Roadmap" });
    fireEvent.click(screen.getByText("Roadmap"), { ctrlKey: true });
    expect(useSessionStore.getState()).toMatchObject({ mainView: "application", activeApplicationTarget: "#/note/roadmap.md" });
    // An item without a target is not a button.
    expect(screen.getByText("Ideas").closest("button")).toBeNull();
  });

  it("runs each kind of action only on a click", () => {
    const sent: string[] = [];
    show(drawn(LIST, LIST_SHAPE), (t) => sent.push(t));
    const [open, full, send] = screen.getAllByTestId("card-action");
    expect(send).toHaveAttribute("title", "Sends: Summarize these two notes.");
    expect(sent).toEqual([]);
    fireEvent.click(open);
    expect(usePanelStore.getState().panels.s1?.at(-1)).toMatchObject({ target: "#/search/octopus" });
    fireEvent.click(send);
    expect(sent).toEqual(["Summarize these two notes."]);
    fireEvent.click(full);
    expect(useSessionStore.getState()).toMatchObject({ mainView: "application", activeApplicationId: "a1" });
  });

  it("sends an item's text as the next message on a click, and only then", () => {
    const sent: string[] = [];
    const ticks: AppCard = {
      ...LIST,
      items: [
        { title: "☐ Whole Foods", send: "Mark done in Sapphire: “Whole Foods” — Recent Plan.md line 12" },
        { title: "Roadmap", target: "#/note/roadmap.md" },
      ],
    };
    show(drawn(ticks, LIST_SHAPE), (t) => sent.push(t));
    const row = screen.getByText("☐ Whole Foods").closest("button");
    expect(row).toHaveAttribute("title", "Sends: Mark done in Sapphire: “Whole Foods” — Recent Plan.md line 12");
    expect(sent).toEqual([]);
    fireEvent.click(row!);
    expect(sent).toEqual(["Mark done in Sapphire: “Whole Foods” — Recent Plan.md line 12"]);
    // Sending opens nothing beside the chat.
    expect(usePanelStore.getState().panels.s1 ?? []).toHaveLength(0);
  });

  it("cannot send from an item where nothing can be sent", () => {
    show(drawn({ ...LIST, items: [{ title: "☐ Whole Foods", send: "Mark done" }] }, LIST_SHAPE));
    expect(screen.getByText("☐ Whole Foods").closest("button")).toBeDisabled();
  });

  it("cannot send where nothing can be sent", () => {
    show(drawn(LIST, LIST_SHAPE));
    expect(screen.getAllByTestId("card-action")[2]).toBeDisabled();
  });

  it("follows a newer version from the store, at the same height", () => {
    show(drawn(LIST, LIST_SHAPE));
    const before = screen.getByTestId("app-data-card").style.height;
    act(() => {
      useSessionStore.getState().upsertCard(
        record({ ...LIST, title: "Still matching", items: LIST.items!.slice(0, 1), status: { label: "Updating", tone: "busy" } }, LIST_SHAPE, { version: 2 })
      );
    });
    const card = screen.getByTestId("app-data-card");
    expect(card).toHaveAttribute("data-version", "2");
    expect(screen.getByTestId("card-title")).toHaveTextContent("Still matching");
    expect(card.style.height).toBe(before);
    // The reserved row stays, blank.
    expect(screen.getAllByTestId("card-item")).toHaveLength(1);
    expect(card.querySelectorAll("li")).toHaveLength(2);
    // An older version never wins.
    act(() => useSessionStore.getState().upsertCard(record(LIST, LIST_SHAPE, { version: 1 })));
    expect(screen.getByTestId("card-title")).toHaveTextContent("Still matching");
  });

  it("says when the call that drew it failed", () => {
    show(drawn(LIST, LIST_SHAPE, { state: "error" }));
    expect(screen.getByTestId("card-status")).toHaveTextContent("Failed");
    expect(screen.getByTestId("card-status")).toHaveAttribute("data-tone", "error");
  });

  it("stays, disabled, when its app is gone", () => {
    useSessionStore.setState({ applications: [{ ...APP, archived: true }] });
    show(drawn(LIST, LIST_SHAPE), () => {});
    const card = screen.getByTestId("app-data-card");
    expect(card).toHaveAttribute("aria-disabled", "true");
    expect(card).toHaveTextContent("This application is no longer available.");
    expect(screen.getByTestId("card-status")).toHaveTextContent("App unavailable");
    for (const b of screen.getAllByTestId("card-action")) expect(b).toBeDisabled();
    expect(screen.getByText("Roadmap").closest("button")).toBeNull();
  });

  it("says why when the call failed", () => {
    show(answer("Error (504) trying to run sapphire__search_notes: Sapphire took longer than 60 s"));
    expect(screen.getByTestId("app-data-card-failed")).toHaveTextContent("took longer than 60 s");
  });

  it("draws nothing for text alone: the result row says it", () => {
    show(answer(JSON.stringify({ text: "No notes match.", card: null })));
    expect(screen.queryByTestId("app-data-card")).toBeNull();
    expect(screen.queryByTestId("app-data-card-pending")).toBeNull();
    expect(screen.queryByTestId("app-data-card-failed")).toBeNull();
  });
});

describe("each layout", () => {
  it("summary: one row per field the shape declared", () => {
    const shape: AppCardShape = { layout: "summary", rows: 1, fields: 3, actions: false };
    show(drawn({ layout: "summary", title: "Roadmap", fields: [{ label: "Folder", value: "projects" }, { label: "Words", value: "812" }, { label: "Changed", value: "today" }] }, shape));
    expect(screen.getAllByTestId("card-field").map((f) => f.textContent)).toEqual(["Folderprojects", "Words812", "Changedtoday"]);
    expect(screen.getByTestId("app-data-card").style.height).toBe(`${cardHeight(shape)}px`);
    expect(screen.queryByTestId("card-actions")).toBeNull();
  });

  it("progress: a bar at its value, or sweeping when it has none", () => {
    const shape: AppCardShape = { layout: "progress", rows: 1, fields: 1, actions: false };
    show(drawn({ layout: "progress", title: "Pulling", progress: { value: 0.42, label: "42 of 100 objects" }, fields: [{ label: "Remote", value: "origin" }] }, shape));
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "42");
    expect(screen.getByText("42 of 100 objects")).toBeTruthy();
    act(() =>
      useSessionStore.getState().upsertCard(
        record({ layout: "progress", title: "Pulling", progress: { value: null, label: "Resolving" }, fields: [{ label: "Remote", value: "origin" }] }, shape, { version: 2 })
      )
    );
    expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
    expect(screen.getByRole("progressbar").querySelector(".card-progress-indeterminate")).not.toBeNull();
  });

  it("media: the app's own image in a 16:9 box, captioned", () => {
    const shape: AppCardShape = { layout: "media", rows: 1, fields: 0, actions: false };
    show(drawn({ layout: "media", title: "Thumbnail", image: "out/thumb.png", caption: "1280 × 720" }, shape));
    const img = screen.getByTestId("card-image");
    expect(img.getAttribute("src")).toBe("/apps/a1/out/thumb.png");
    expect(screen.getByTestId("card-body")).toHaveClass("aspect-video");
    expect(screen.getByText("1280 × 720")).toBeTruthy();
  });
});

describe("cardHeight", () => {
  it("is fixed by the shape, never by what a version says", () => {
    expect(cardHeight({ layout: "list", rows: 2, fields: 0, actions: true })).toBe(2 + 56 + 2 * 28 + 9 + 41);
    expect(cardHeight({ layout: "summary", rows: 1, fields: 0, actions: false })).toBe(2 + 56);
    expect(cardHeight({ layout: "media", rows: 1, fields: 0, actions: false })).toBeNull();
  });
});

vi.mock("../api/applications", async (orig) => ({
  ...(await orig<typeof import("../api/applications")>()),
  primeAppCookie: vi.fn(),
}));
