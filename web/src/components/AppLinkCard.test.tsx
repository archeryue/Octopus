/**
 * The card a `mcp__apps__open` call renders as (apps-in-the-conversation.md
 * §5.3): read from the call's own result, opening the panel on click and the
 * full view on ⌘/Ctrl-click, and one fixed shape in every state.
 */

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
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

const LINK = { app: "a1", target: "#/note/x", title: "Note X", subtitle: "Sapphire" };

const call: Message = {
  role: "assistant",
  type: "tool_use",
  tool_name: "mcp__apps__open",
  tool_use_id: "toolu_9",
  tool_input: { app: "Sapphire", target: "#/note/x", title: "Note X" },
};
const answer = (content: string, is_error = false): Message => ({
  role: "tool",
  type: "tool_result",
  tool_use_id: "toolu_9",
  content,
  is_error,
});

function show(result?: Message) {
  useSessionStore.setState({ messages: { s1: result ? [call, result] : [call] } });
  return render(<MessageBubble message={call} sessionId="s1" />);
}

beforeEach(() => {
  useSessionStore.setState({ applications: [APP], mainView: "chat", activeApplicationId: null });
  usePanelStore.setState({ panels: {} });
});
afterEach(cleanup);

describe("an app link in the conversation", () => {
  it("holds its place while the call has no answer", () => {
    show();
    expect(screen.getByTestId("app-link-pending")).toHaveClass("h-16");
  });

  it("shows the link Octopus answered with, and opens it beside the chat", () => {
    show(answer(JSON.stringify({ link: LINK })));
    const card = screen.getByTestId("app-link-card");
    expect(card).toHaveClass("h-16");
    expect(card).toHaveTextContent("Note X");
    expect(card).toHaveTextContent("Sapphire · #/note/x");
    fireEvent.click(screen.getByRole("button", { name: "Open Note X beside the conversation" }));
    expect(usePanelStore.getState().panels.s1).toEqual([
      expect.objectContaining({ ...LINK, seq: expect.any(Number) }),
    ]);
    expect(useSessionStore.getState().mainView).toBe("chat");
  });

  it("opens full width on ⌘/Ctrl-click and from its own button", () => {
    show(answer(JSON.stringify({ link: LINK })));
    fireEvent.click(screen.getByRole("button", { name: "Open Note X beside the conversation" }), { ctrlKey: true });
    expect(useSessionStore.getState()).toMatchObject({
      mainView: "application",
      activeApplicationId: "a1",
      activeApplicationTarget: "#/note/x",
    });
    expect(usePanelStore.getState().panels.s1).toBeUndefined();
    useSessionStore.setState({ mainView: "chat" });
    fireEvent.click(screen.getByRole("button", { name: "Open Note X full width" }));
    expect(useSessionStore.getState().mainView).toBe("application");
  });

  it("says why when there is no link", () => {
    show(answer("Error: couldn't open 'Notion': No app 'Notion'. The apps there are: 'Sapphire'"));
    const card = screen.getByTestId("app-link-refused");
    expect(card).toHaveClass("h-16");
    expect(card).toHaveTextContent("No app 'Notion'");
  });

  it("says how the app is now, not how it was when it was linked", () => {
    show(answer(JSON.stringify({ link: LINK })));
    expect(screen.queryByTestId("app-link-status")).toBeNull();
    act(() => useSessionStore.setState({ applications: [{ ...APP, status: "building" } as Application] }));
    expect(screen.getByTestId("app-link-status")).toHaveTextContent("Building");
    act(() => useSessionStore.setState({ applications: [{ ...APP, status: "failed" } as Application] }));
    expect(screen.getByTestId("app-link-status")).toHaveTextContent("Build failed");
    expect(screen.getByTestId("app-link-card")).toHaveClass("h-16");
  });

  it("stays, disabled, when its app is gone", () => {
    useSessionStore.setState({ applications: [{ ...APP, archived: true }] });
    show(answer(JSON.stringify({ link: LINK })));
    const card = screen.getByTestId("app-link-card");
    expect(card).toHaveAttribute("aria-disabled", "true");
    expect(card).toHaveTextContent("no longer available");
    expect(screen.queryByRole("button")).not.toBeNull(); // only the tool header
    expect(screen.queryByRole("button", { name: /Open Note X/ })).toBeNull();
  });
});

describe("an artifact in the conversation", () => {
  const ARTIFACTS = { ...APP, id: "art", name: "Artifacts", icon: null } as unknown as Application;
  const publish: Message = {
    role: "assistant",
    type: "tool_use",
    tool_name: "mcp__artifacts__publish",
    tool_use_id: "toolu_7",
    tool_input: { path: "out/q3.md", title: "Q3 memo" },
  };
  const reply = (content: string, is_error = false): Message => ({
    role: "tool",
    type: "tool_result",
    tool_use_id: "toolu_7",
    content,
    is_error,
  });
  const artifact = { id: "x1", title: "Q3 memo", path: "out/q3.md" };
  const link = { app: "art", target: "#/a/x1", title: "Q3 memo", subtitle: "Artifacts" };

  function publishThen(result?: Message) {
    useSessionStore.setState({
      applications: [ARTIFACTS],
      messages: { s1: result ? [publish, result] : [publish] },
    });
    return render(<MessageBubble message={publish} sessionId="s1" />);
  }

  it("holds its place while publishing", () => {
    publishThen();
    expect(screen.getByTestId("artifact-pending")).toHaveClass("h-16");
  });

  it("is a card captioned with the file, opening Artifacts beside the chat", () => {
    publishThen(reply(JSON.stringify({ artifact, link })));
    const card = screen.getByTestId("app-link-card");
    expect(card).toHaveTextContent("Q3 memo");
    expect(card).toHaveTextContent("Artifacts · out/q3.md");
    expect(card).not.toHaveTextContent("#/a/x1");
    fireEvent.click(screen.getByLabelText("Open Q3 memo beside the conversation"));
    expect(usePanelStore.getState().panels.s1?.at(-1)).toMatchObject({
      app: "art",
      target: "#/a/x1",
    });
  });

  it("says it was published when there is no Artifacts to open it in", () => {
    publishThen(reply(JSON.stringify({ artifact, link: null })));
    const card = screen.getByTestId("artifact-unlinked");
    expect(card).toHaveTextContent("Q3 memo");
    expect(card).toHaveTextContent("restore Artifacts");
  });

  it("says why it was not published", () => {
    publishThen(reply("Error: couldn't publish 'x': File not found: 'x'"));
    expect(screen.getByTestId("artifact-refused")).toHaveTextContent("File not found");
  });
});
