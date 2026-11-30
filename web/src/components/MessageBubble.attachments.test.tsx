/**
 * A message's files open in the viewer; saving one is its own button
 * (apps-in-the-conversation.md §3.1).
 */

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
import { useSessionStore, type AttachmentMetadata } from "../stores/sessionStore";

const file = (id: string, filename: string, mime_type: string, extra = {}): AttachmentMetadata => ({
  id,
  filename,
  mime_type,
  size: 2048,
  ...extra,
});

const attachments = [
  file("a1", "shot.png", "image/png", { width: 800, height: 600 }),
  file("a2", "data.zip", "application/zip"),
];

beforeEach(() => useSessionStore.setState({ token: "tok", viewer: null }));
afterEach(() => {
  cleanup();
  useSessionStore.setState({ viewer: null });
});

function renderMessage() {
  return render(
    <MessageBubble
      message={{ role: "user", type: "text", content: "see these", attachments }}
      sessionId="s1"
    />
  );
}

describe("a message's attachments", () => {
  it("open the viewer on the one clicked, among the message's files", () => {
    renderMessage();
    fireEvent.click(screen.getByRole("button", { name: "Open data.zip" }));
    const sources = [
      { kind: "attachment", sessionId: "s1", attachmentId: "a1" },
      { kind: "attachment", sessionId: "s1", attachmentId: "a2" },
    ];
    expect(useSessionStore.getState().viewer).toEqual({ source: sources[1], siblings: sources });
    fireEvent.click(screen.getByRole("button", { name: "Open shot.png" }));
    expect(useSessionStore.getState().viewer?.source).toEqual(sources[0]);
  });

  it("are never a download when clicked — that is the download button", () => {
    renderMessage();
    for (const name of ["shot.png", "data.zip"]) {
      const open = screen.getByRole("button", { name: `Open ${name}` });
      expect(open.closest("a")).toBeNull();
      const save = screen.getByRole("link", { name: `Download ${name}` });
      expect(save.getAttribute("download")).toBe(name);
      expect(save.getAttribute("href")).toMatch(/\/api\/sessions\/s1\/attachments\/a\d\?download=1&token=tok$/);
    }
  });

  it("keep a thumbnail's reserved size and show it inline", () => {
    renderMessage();
    const img = screen.getByRole("img", { name: "shot.png" });
    expect(img.getAttribute("src")).toMatch(/\/attachments\/a1\?token=tok$/);
    expect(img.style.width).not.toBe("");
    expect(img.style.height).not.toBe("");
  });

  it("give an icon-sized image a frame big enough to click, without enlarging it", () => {
    render(
      <MessageBubble
        message={{
          role: "user",
          type: "text",
          content: "tiny",
          attachments: [file("t1", "dot.png", "image/png", { width: 2, height: 2 })],
        }}
        sessionId="s1"
      />
    );
    const img = screen.getByRole("img", { name: "dot.png" });
    expect([img.style.width, img.style.height]).toEqual(["2px", "2px"]);
    const frame = screen.getByRole("button", { name: "Open dot.png" });
    expect([frame.style.minWidth, frame.style.minHeight]).toEqual(["48px", "48px"]);
  });
});
